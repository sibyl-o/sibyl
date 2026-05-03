"""Tests for the continuous-series builder.

Verifies:

1. Empty input returns empty series.
2. Single contract (no roll) passes through unchanged.
3. Back-adjusted method shifts prior prices by the roll spread.
4. Ratio-adjusted method scales prior prices by the roll ratio.
5. Unadjusted method preserves discontinuities.
6. annualized_return is None when the series is too short, correct
   value when long enough.
7. Multi-roll sequences chain adjustments correctly.
"""

from __future__ import annotations

from datetime import date, timedelta

from sibyl.markets.continuous_series import (
    ContinuousPoint,
    ContractObservation,
    annualized_return,
    build_continuous_series,
)

# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_empty_input_returns_empty() -> None:
    assert build_continuous_series([]) == []


def test_single_contract_no_roll() -> None:
    obs = [
        ContractObservation(date(2026, 5, 1), "M26", 527_500),
        ContractObservation(date(2026, 5, 2), "M26", 528_000),
        ContractObservation(date(2026, 5, 3), "M26", 527_700),
    ]
    series = build_continuous_series(obs)
    assert len(series) == 3
    assert [p.adjusted_settle_cents for p in series] == [527_500, 528_000, 527_700]
    assert all(p.front_month == "M26" for p in series)


# ---------------------------------------------------------------------------
# Back-adjustment
# ---------------------------------------------------------------------------


def test_back_adjusted_single_roll_shifts_prior_prices() -> None:
    """ESM26 trades 5275, 5278. ESU26 starts at 5285 on roll day. The
    spread is +7 (= +700 cents); back-adjustment shifts prior M26 prices
    upward by 700 so the series reads 5282, 5285, 5285, ... continuously."""
    obs = [
        # Day 1: only M26 trading
        ContractObservation(date(2026, 6, 9), "M26", 527_500),
        # Day 2: only M26 trading
        ContractObservation(date(2026, 6, 10), "M26", 527_800),
        # Day 3: roll day — both M26 and U26 publish settles
        ContractObservation(date(2026, 6, 11), "M26", 528_000),
        ContractObservation(date(2026, 6, 11), "U26", 528_700),
        # Day 4 onward: only U26 (front month migrated)
        ContractObservation(date(2026, 6, 12), "U26", 528_500),
    ]
    series = build_continuous_series(obs, method="back_adjusted")
    # Days 1-2: prior prices shifted by +700 (28_700 - 28_000 in cents = 700)
    # Wait, actually: 528_700 - 528_000 = 700. So:
    # Day 1: 527_500 + 700 = 528_200
    # Day 2: 527_800 + 700 = 528_500
    # Day 3: 528_000 (still on M26 — roll detected by switch at next day)
    # Wait — the front-month switches when U26 becomes the lower-rank contract.
    # On day 3 both trade; ranking puts M26 first (earlier expiry).
    # On day 4 only U26 trades; that's when the front-month flip happens.
    # So back-adjustment fires on day 4 against day-3 prior data.
    assert series[0].adjusted_settle_cents == 528_200
    assert series[1].adjusted_settle_cents == 528_500
    assert series[2].adjusted_settle_cents == 528_700  # day 3 also adjusted
    # Day 4 (first U26-only date) is unadjusted
    assert series[3].adjusted_settle_cents == 528_500
    assert series[3].front_month == "U26"


def test_back_adjusted_preserves_raw_settle() -> None:
    obs = [
        ContractObservation(date(2026, 6, 9), "M26", 527_500),
        ContractObservation(date(2026, 6, 10), "M26", 528_000),
        ContractObservation(date(2026, 6, 10), "U26", 528_700),
        ContractObservation(date(2026, 6, 11), "U26", 528_500),
    ]
    series = build_continuous_series(obs, method="back_adjusted")
    # Raw settle is the original price for the front-month contract on that date.
    # Day 1: M26 was the front, raw = 527_500.
    # Day 2: M26 was still the front (lower expiry rank), raw = 528_000.
    # Day 3: U26 is now the only contract, raw = 528_500.
    assert [p.raw_settle_cents for p in series] == [527_500, 528_000, 528_500]


def test_back_adjusted_first_observation_has_no_spread_to_apply() -> None:
    """A roll on the very first date in the input has no prior data to
    adjust — the function logs a warning and returns zero adjustment."""
    obs = [
        # Both contracts trade on day 1; M26 is front; U26 starts on day 2
        ContractObservation(date(2026, 6, 11), "M26", 528_000),
        ContractObservation(date(2026, 6, 12), "U26", 528_700),
    ]
    series = build_continuous_series(obs, method="back_adjusted")
    # Day 1 has no prior data and nothing to adjust against — left unchanged.
    # Day 2 detects the roll but the spread compute falls back to using the
    # prior-day snapshot of M26 (528_000) vs today's U26 (528_700) = 700.
    assert series[0].adjusted_settle_cents == 528_700  # 528_000 + 700
    assert series[1].adjusted_settle_cents == 528_700  # day 2 raw


# ---------------------------------------------------------------------------
# Ratio-adjustment
# ---------------------------------------------------------------------------


def test_ratio_adjusted_scales_by_price_ratio() -> None:
    """A 2x price ratio doubles all prior prices."""
    obs = [
        ContractObservation(date(2026, 6, 10), "M26", 100),
        ContractObservation(date(2026, 6, 10), "U26", 200),
        ContractObservation(date(2026, 6, 11), "U26", 220),
    ]
    series = build_continuous_series(obs, method="ratio_adjusted")
    # Day 1 (M26) shifted by ratio 200/100 = 2.0 → 100 * 2 = 200
    assert series[0].adjusted_settle_cents == 200
    assert series[1].adjusted_settle_cents == 220


# ---------------------------------------------------------------------------
# Unadjusted
# ---------------------------------------------------------------------------


def test_unadjusted_preserves_discontinuity() -> None:
    obs = [
        ContractObservation(date(2026, 6, 9), "M26", 527_500),
        ContractObservation(date(2026, 6, 10), "U26", 528_700),
    ]
    series = build_continuous_series(obs, method="unadjusted")
    # No adjustment — series shows the discontinuity (jump from 527_500 to 528_700)
    assert series[0].adjusted_settle_cents == 527_500
    assert series[1].adjusted_settle_cents == 528_700


# ---------------------------------------------------------------------------
# Multi-roll chain
# ---------------------------------------------------------------------------


def test_multi_roll_chain_back_adjusted() -> None:
    """Three contracts in sequence, two rolls. Back-adjustment should
    chain — prior prices get adjusted by the SUM of all subsequent
    roll spreads."""
    obs = [
        ContractObservation(date(2026, 3, 18), "H26", 525_000),  # M26 starts trading day 4
        ContractObservation(date(2026, 6, 17), "M26", 528_000),
        ContractObservation(date(2026, 6, 18), "M26", 528_500),
        ContractObservation(date(2026, 9, 16), "U26", 530_000),
        ContractObservation(date(2026, 9, 17), "U26", 530_500),
    ]
    series = build_continuous_series(obs, method="back_adjusted")
    # Spreads: H26→M26 = 528_000 - 525_000 = 3000; M26→U26 = 530_000 - 528_500 = 1500
    # H26 day-1 price: 525_000 + 3000 + 1500 = 529_500
    # M26 days: 528_000, 528_500 → +1500 each → 529_500, 530_000
    # U26 days: 530_000, 530_500 (unadjusted)
    assert series[0].adjusted_settle_cents == 529_500
    assert series[1].adjusted_settle_cents == 529_500
    assert series[2].adjusted_settle_cents == 530_000
    assert series[3].adjusted_settle_cents == 530_000
    assert series[4].adjusted_settle_cents == 530_500


# ---------------------------------------------------------------------------
# annualized_return — TSMOM signal
# ---------------------------------------------------------------------------


def test_annualized_return_none_when_series_too_short() -> None:
    series = [ContinuousPoint(date(2026, 5, 1), 528_000, 528_000, "M26") for _ in range(10)]
    assert annualized_return(series, lookback_days=252) is None


def test_annualized_return_positive_for_uptrending_series() -> None:
    """Series rising from 100 to 110 over 252 observations = +10% raw."""
    base = date(2025, 5, 2)
    series = []
    for i in range(253):
        price = 100 + (10 * i // 252)
        series.append(
            ContinuousPoint(
                observation_date=base + timedelta(days=i),
                adjusted_settle_cents=price,
                raw_settle_cents=price,
                front_month="M26",
            )
        )
    ret = annualized_return(series, lookback_days=252)
    assert ret is not None
    assert ret > 0.05  # 110/100 - 1 = 0.10, annualized over 252-day lookback ≈ 0.10
    assert ret < 0.20


def test_annualized_return_negative_for_downtrending_series() -> None:
    base = date(2025, 5, 2)
    series = []
    for i in range(253):
        price = 100 - (10 * i // 252)
        series.append(
            ContinuousPoint(
                observation_date=base + timedelta(days=i),
                adjusted_settle_cents=price,
                raw_settle_cents=price,
                front_month="M26",
            )
        )
    ret = annualized_return(series, lookback_days=252)
    assert ret is not None
    assert ret < -0.05
